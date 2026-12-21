package io.llight.keycloak.qa;

import jakarta.ws.rs.core.Response;
import java.io.IOException;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.time.Instant;
import java.util.HexFormat;
import java.util.Map;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.keycloak.OAuth2Constants;
import org.keycloak.models.AbstractKeycloakTransaction;
import org.keycloak.models.AuthenticatedClientSessionModel;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserSessionModel;
import org.keycloak.models.utils.KeycloakModelUtils;
import org.keycloak.protocol.oidc.grants.AuthorizationCodeGrantType;
import org.keycloak.protocol.oidc.grants.AuthorizationCodeGrantTypeFactory;
import org.keycloak.protocol.oidc.grants.OAuth2GrantType;
import org.keycloak.representations.AccessTokenResponse;
import org.keycloak.services.CorsErrorResponseException;
import org.keycloak.util.JsonSerialization;

/** Adds a redacted, passive QA grant observation to the stock Keycloak grant provider. */
public final class QaAuthorizationCodeAuditFactory extends AuthorizationCodeGrantTypeFactory {
    private static final System.Logger LOG = System.getLogger("io.llight.keycloak.qa.grant-audit");
    private static final System.Logger DIAGNOSTICS = System.getLogger("io.llight.keycloak.qa.grant-audit-diagnostics");
    private static final HexFormat HEX = HexFormat.of();
    private static final String REALM = "pharos-access-qa";
    static final String ISSUED = "issued";
    static final String CONSUMED = "already-consumed";
    private static final int CONSUMER_OBSERVATION_SECONDS = 300;
    private final SecretKeySpec auditKey = configuredKey(System.getenv("PHAROS_QA_GRANT_AUDIT_KEY"));

    @Override
    public int order() {
        return super.order() + 1;
    }

    @Override
    public OAuth2GrantType create(KeycloakSession session) {
        return auditKey == null ? super.create(session) : new Grant(auditKey);
    }

    static SecretKeySpec configuredKey(String hex) {
        if (hex == null || hex.length() != 64) {
            return null;
        }
        try {
            return new SecretKeySpec(HEX.parseHex(hex), "HmacSHA256");
        } catch (IllegalArgumentException ignored) {
            return null;
        }
    }

    /** Maps a stock exchange for one of the five registered subjects. */
    static String registeredSubject(String client, String redirect) {
        return switch (client) {
            case "account" -> "qa:keycloak-code:account:issuer-account-service";
            case "account-console" -> "qa:keycloak-code:account-console:issuer-account-console";
            case "security-admin-console" -> "qa:keycloak-code:security-admin-console:issuer-admin-console";
            case "pharos" -> pharosSubject(redirect);
            default -> null;
        };
    }

    private static String pharosSubject(String redirect) {
        if (redirect == null) {
            return null;
        }
        try {
            URI uri = URI.create(redirect);
            if (!"https".equals(uri.getScheme()) || uri.getRawUserInfo() != null
                    || uri.getRawFragment() != null || (uri.getPort() != -1 && uri.getPort() != 443)) {
                return null;
            }
            if ("access.llight.io".equals(uri.getHost()) && "/__pharos/keycloak/callback".equals(uri.getRawPath())) {
                return "qa:keycloak-code:pharos:access";
            }
            if ("pharos.llight.io".equals(uri.getHost()) && "/proof/__pharos/keycloak/callback".equals(uri.getRawPath())) {
                return "qa:keycloak-code:pharos:proof";
            }
        } catch (IllegalArgumentException ignored) {
            // A redirect outside the approved bindings has no audit subject.
        }
        return null;
    }

    /** Keeps credential material out of the audit cache and emitted records. */
    static String privateKey(SecretKeySpec key, String realm, String client, String code) {
        if (code == null || code.isEmpty() || code.length() > 4096) {
            return null;
        }
        return "llight:qa:committed-code:" + digest(key, realm + "\0" + client + "\0", code);
    }

    /** Binds the exact credential issued for a registered subject without exporting that credential. */
    static String correlation(SecretKeySpec key, String subject, String credential) {
        if (credential == null || credential.isEmpty() || credential.length() > 16384) {
            return null;
        }
        return digest(key, "llight.qa.grant-consumer.v1\0" + subject + "\0", credential);
    }

    private static String digest(SecretKeySpec key, String prefix, String credential) {
        try {
            Mac digest = Mac.getInstance(key.getAlgorithm());
            digest.init(key);
            digest.update(prefix.getBytes(StandardCharsets.UTF_8));
            byte[] input = credential.getBytes(StandardCharsets.UTF_8);
            try {
                return HEX.formatHex(digest.doFinal(input));
            } finally {
                java.util.Arrays.fill(input, (byte) 0);
            }
        } catch (GeneralSecurityException failure) {
            throw new IllegalStateException("QA audit HMAC unavailable", failure);
        }
    }

    /** Carries exact issuer-owned session identity inside Keycloak's private short-lived store. */
    record AcceptedGrant(String subject, String session, String clientSession, String user,
            String correlation, long expires) {
        Map<String, String> notes() {
            return Map.of("subject", subject, "session", session, "client_session", clientSession, "user", user,
                    "correlation", correlation, "expires", Long.toString(expires));
        }

        static AcceptedGrant read(Map<String, String> notes) {
            if (notes == null || !notes.keySet().equals(java.util.Set.of(
                    "subject", "session", "client_session", "user", "correlation", "expires"))) {
                return null;
            }
            return new AcceptedGrant(notes.get("subject"), notes.get("session"), notes.get("client_session"),
                    notes.get("user"), notes.get("correlation"), Long.parseLong(notes.get("expires")));
        }

        boolean canObserve(UserSessionModel owner, AuthenticatedClientSessionModel client, long now) {
            return expires > now && (owner == null
                    || (owner.getUser() != null && user.equals(owner.getUser().getId())
                    && (client == null || clientSession.equals(client.getId()))));
        }
    }

    private static final class Grant extends AuthorizationCodeGrantType {
        private final SecretKeySpec key;

        Grant(SecretKeySpec key) {
            this.key = key;
        }

        @Override
        public Response process(Context context) {
            String slot = auditSlot(context);
            if (slot == null) {
                try {
                    return super.process(context);
                } catch (CorsErrorResponseException rejected) {
                    observe(() -> reportUnboundRejection(context));
                    throw rejected;
                }
            }
            AcceptedGrant accepted = observedGrant(context, slot);
            Response response;
            try (var emitted = QaIssuerRejectionEventFactory.begin(
                    context.getRealm().getId(), context.getClient().getClientId())) {
                try {
                    response = super.process(context);
                } catch (CorsErrorResponseException rejected) {
                    observe(() -> {
                        if (!emitted.invalidCodeRejectionObserved()) {
                            reportUnclassifiedRejection(context);
                            return;
                        }
                        if (accepted != null) {
                            afterRetirement(context, slot, accepted);
                        } else {
                            String subject = registeredSubject(context.getClient().getClientId(),
                                    context.getFormParams().getFirst(OAuth2Constants.REDIRECT_URI));
                            if (subject != null) {
                                DIAGNOSTICS.log(System.Logger.Level.INFO,
                                        "QA issuer rejection has no retained audit binding for {0}", subject);
                            }
                        }
                    });
                    throw rejected;
                }
            }
            if (response.getStatusInfo().getFamily() == Response.Status.Family.SUCCESSFUL
                    && response.getEntity() instanceof AccessTokenResponse tokens) {
                observe(() -> rememberAfterCommit(context, slot, tokens));
            }
            return response;
        }

        /** Reports audit observer gaps without exporting request or credential data. */
        private static void reportUnboundRejection(Context context) {
            if (!REALM.equals(context.getRealm().getName()) || context.getClient() == null) {
                return;
            }
            String subject = registeredSubject(context.getClient().getClientId(),
                    context.getFormParams().getFirst(OAuth2Constants.REDIRECT_URI));
            if (subject != null) {
                DIAGNOSTICS.log(System.Logger.Level.INFO,
                        "QA issuer rejection reached the audit observer without a registered audit slot for {0}", subject);
            }
        }

        /** Records that a stock rejection lacked the classification required for a retirement receipt. */
        private static void reportUnclassifiedRejection(Context context) {
            if (!REALM.equals(context.getRealm().getName()) || context.getClient() == null) {
                return;
            }
            String subject = registeredSubject(context.getClient().getClientId(),
                    context.getFormParams().getFirst(OAuth2Constants.REDIRECT_URI));
            if (subject != null) {
                DIAGNOSTICS.log(System.Logger.Level.INFO,
                        "QA issuer rejection reached the audit observer without a qualifying event classification for {0}", subject);
            }
        }

        private String auditSlot(Context context) {
            if (!REALM.equals(context.getRealm().getName()) || context.getClient() == null) {
                return null;
            }
            String client = context.getClient().getClientId();
            if (!"pharos".equals(client) && registeredSubject(client, null) == null) {
                return null;
            }
            try {
                return privateKey(key, context.getRealm().getId(), context.getClient().getId(),
                        context.getFormParams().getFirst(OAuth2Constants.CODE));
            } catch (RuntimeException failure) {
                LOG.log(System.Logger.Level.DEBUG, "QA grant audit registry unavailable");
                return null;
            }
        }

        private static AcceptedGrant observedGrant(Context context, String slot) {
            try {
                KeycloakSession session = context.getSession();
                AcceptedGrant accepted = AcceptedGrant.read(session.singleUseObjects().get(slot));
                if (accepted == null) {
                    return null;
                }
                var owner = session.sessions().getUserSession(context.getRealm(), accepted.session());
                var client = owner == null ? null : owner.getAuthenticatedClientSessionByClient(context.getClient().getId());
                return accepted.canObserve(owner, client, Instant.now().getEpochSecond()) ? accepted : null;
            } catch (RuntimeException failure) {
                LOG.log(System.Logger.Level.DEBUG, "QA grant audit registry unavailable");
                return null;
            }
        }

        private void rememberAfterCommit(Context context, String slot, AccessTokenResponse tokens) {
            var event = context.getEvent().getEvent();
            String subject = registeredSubject(context.getClient().getClientId(),
                    context.getFormParams().getFirst(OAuth2Constants.REDIRECT_URI));
            if (subject == null || event.getSessionId() == null || event.getUserId() == null) {
                return;
            }
            var session = context.getSession();
            var owner = session.sessions().getUserSession(context.getRealm(), event.getSessionId());
            String clientId = context.getClient().getId();
            var client = owner == null ? null : owner.getAuthenticatedClientSessionByClient(clientId);
            if (client == null || client.getId() == null) {
                return;
            }
            String credential = "pharos".equals(context.getClient().getClientId()) ? tokens.getIdToken() : tokens.getToken();
            String binding = correlation(key, subject, credential);
            // A committed code can be rejected after its original use window while its grant remains active.
            long ttl = Math.min(tokens.getExpiresIn(), CONSUMER_OBSERVATION_SECONDS);
            if (binding == null || ttl <= 0) {
                return;
            }
            var accepted = new AcceptedGrant(subject, event.getSessionId(), client.getId(), event.getUserId(),
                    binding, Instant.now().getEpochSecond() + ttl);
            session.getTransactionManager().enlistAfterCompletion(new AbstractKeycloakTransaction() {
                @Override
                protected void commitImpl() {
                    observe(() -> {
                        KeycloakModelUtils.runJobInTransaction(session.getKeycloakSessionFactory(),
                                session.getContext(), fresh -> {
                                    fresh.singleUseObjects().put(slot, ttl, accepted.notes());
                                    RealmModel realm = fresh.getContext().getRealm();
                                    if (realm != null) {
                                        int grants = countClients(fresh, realm, accepted.session(), clientId);
                                        publish(fresh, realm, accepted, clientId, ISSUED, true, grants);
                                    }
                                });
                    });
                }

                @Override
                protected void rollbackImpl() {
                    // A rolled-back exchange never establishes an accepted grant.
                }
            });
        }

        /** Observes the actual terminal state after either transaction outcome. */
        private static void afterRetirement(Context context, String slot, AcceptedGrant accepted) {
            String client = context.getClient().getId();
            KeycloakSession session = context.getSession();
            KeycloakModelUtils.enlistAfterRollback(session, lookup -> observe(() ->
                    recordRetirement(lookup.session(), slot, accepted, client)));
            session.getTransactionManager().enlistAfterCompletion(new AbstractKeycloakTransaction() {
                @Override
                protected void commitImpl() {
                    observe(() -> KeycloakModelUtils.runJobInTransaction(session.getKeycloakSessionFactory(),
                            session.getContext(), fresh -> recordRetirement(fresh, slot, accepted, client)));
                }

                @Override
                protected void rollbackImpl() {
                    // The stock rollback callback is observed above.
                }
            });
        }

        /** Measures remaining grants independently and emits only a verified audit outcome. */
        private static void recordRetirement(KeycloakSession fresh, String slot, AcceptedGrant accepted,
                String client) {
            RealmModel realm = fresh.getContext().getRealm();
            if (realm == null || !accepted.equals(AcceptedGrant.read(fresh.singleUseObjects().remove(slot)))) {
                DIAGNOSTICS.log(System.Logger.Level.INFO,
                        "QA issuer terminal state has no matching retained audit binding for {0}", accepted.subject());
                return;
            }
            int remaining = countClients(fresh, realm, accepted.session(), client);
            publish(fresh, realm, accepted, client, CONSUMED, false, remaining);
        }
    }

    /** Makes the phase visible to the consumer with the same clock used by the issuer event. */
    private static void publish(KeycloakSession session, RealmModel realm, AcceptedGrant grant, String client,
            String decision, boolean issued, int remaining) {
        Instant eventAt = Instant.now();
        if (!grant.subject().startsWith("qa:keycloak-code:pharos:")) {
            session.singleUseObjects().put(consumerSlot(grant.correlation()), CONSUMER_OBSERVATION_SECONDS,
                    Map.of("realm", realm.getId(), "subject", grant.subject(), "session", grant.session(),
                            "client", client, "decision", decision));
        }
        emit(grant.subject(), grant.correlation(), decision, issued, remaining, eventAt);
    }

    static String consumerSlot(String correlation) {
        return "llight:qa:consumer:" + correlation;
    }

    static int countClients(KeycloakSession session, RealmModel realm, String sid, String client) {
        return countClient(session.sessions().getUserSession(realm, sid), client)
                + countClient(session.sessions().getOfflineUserSession(realm, sid), client);
    }

    private static int countClient(UserSessionModel owner, String client) {
        return owner != null && owner.getAuthenticatedClientSessionByClient(client) != null ? 1 : 0;
    }

    /** Writes the actual stock grant result and associated session count without credentials. */
    private static void emit(String subject, String correlation, String decision, boolean issued, int remaining,
            Instant eventAt) {
        try {
            LOG.log(System.Logger.Level.INFO, JsonSerialization.writeValueAsString(Map.of(
                    "subject", subject, "correlation_sha256", correlation, "decision", decision,
                    "grant_issued", issued, "associated_grants", remaining,
                    "event_at", eventAt.toString())));
        } catch (IOException failure) {
            LOG.log(System.Logger.Level.DEBUG, "QA grant audit observation unavailable");
        }
    }

    private static void observe(Runnable audit) {
        try {
            audit.run();
        } catch (RuntimeException failure) {
            LOG.log(System.Logger.Level.DEBUG, "QA grant audit observation unavailable");
        }
    }
}
