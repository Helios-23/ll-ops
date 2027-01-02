package io.llight.keycloak.qa;

import java.util.Arrays;
import java.util.List;
import java.util.HashSet;
import java.util.Set;
import jakarta.ws.rs.core.MultivaluedMap;
import org.keycloak.events.EventBuilder;
import org.keycloak.http.HttpRequest;
import org.keycloak.forms.login.LoginFormsProvider;
import org.keycloak.models.ClientModel;
import org.keycloak.protocol.oidc.OIDCLoginProtocolService;
import org.keycloak.protocol.oidc.endpoints.AuthorizationEndpoint;
import org.keycloak.services.managers.AuthenticationSessionManager;
import org.keycloak.models.Constants;
import org.keycloak.models.KeycloakSession;
import org.keycloak.models.RealmModel;
import org.keycloak.models.UserModel;
import org.keycloak.models.UserSessionModel;
import org.keycloak.protocol.oidc.OIDCLoginProtocol;
import org.keycloak.protocol.oidc.OIDCLoginProtocolFactory;
import org.keycloak.protocol.oidc.OIDCProviderConfig;
import org.keycloak.sessions.AuthenticationSessionModel;
import org.keycloak.protocol.oidc.utils.OIDCResponseType;
import org.keycloak.provider.ProviderConfigProperty;
import org.keycloak.representations.idm.ClientPolicyExecutorConfigurationRepresentation;
import org.keycloak.services.clientpolicy.ClientPolicyContext;
import org.keycloak.services.clientpolicy.ClientPolicyEvent;
import org.keycloak.services.clientpolicy.ClientPolicyException;
import org.keycloak.services.clientpolicy.context.AuthorizationRequestContext;
import org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProvider;
import org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProviderFactory;
import org.keycloak.models.KeycloakSessionFactory;
import org.keycloak.Config;
import org.keycloak.protocol.oidc.OIDCWellKnownProviderFactory;
import org.keycloak.protocol.oidc.representations.OIDCConfigurationRepresentation;
import org.keycloak.wellknown.WellKnownProvider;

/** Keeps the standard OIDC implementation and enforces the QA password-change freshness policy. */
public final class QaPasswordReauthenticationFactory extends OIDCLoginProtocolFactory {
    /** Advertises only response types admitted by an enabled, realm-wide response policy. */
    public static final class DiscoveryFactory extends OIDCWellKnownProviderFactory {
        @Override
        public int order() { return super.order() + 1; }

        @Override
        public WellKnownProvider create(KeycloakSession session) {
            WellKnownProvider standard = super.create(session);
            return new WellKnownProvider() {
                @Override
                public Object getConfig() {
                    Object value = standard.getConfig();
                    if (value instanceof OIDCConfigurationRepresentation configuration && realmWidePolicy(session)) {
                        Set<String> allowed = Set.of("code", "id_token", "code id_token", "id_token code");
                        configuration.setResponseTypesSupported(configuration.getResponseTypesSupported().stream()
                                .filter(allowed::contains).toList());
                    }
                    return value;
                }

                @Override
                public void close() { standard.close(); }
            };
        }

        private static boolean realmWidePolicy(KeycloakSession session) {
            try {
                RealmModel realm = session.getContext().getRealm();
                var profiles = session.clientPolicy().getClientProfiles(realm, false).getProfiles();
                var policies = session.clientPolicy().getClientPolicies(realm, false).getPolicies();
                if (profiles == null || policies == null) return false;
                Set<String> guarded = new HashSet<>();
                for (var profile : profiles) {
                    if (profile.getExecutors() != null && profile.getExecutors().stream().anyMatch(
                            executor -> ResponseTypeFactory.ID.equals(executor.getExecutorProviderId()))) {
                        guarded.add(profile.getName());
                    }
                }
                for (var policy : policies) {
                    if (!Boolean.TRUE.equals(policy.isEnabled()) || policy.getProfiles() == null
                            || policy.getConditions() == null || policy.getConditions().size() != 1) continue;
                    var condition = policy.getConditions().getFirst();
                    if ("any-client".equals(condition.getConditionProviderId())
                            && (condition.getConfiguration() == null || condition.getConfiguration().isEmpty())
                            && policy.getProfiles().stream().anyMatch(guarded::contains)) return true;
                }
            } catch (ClientPolicyException exception) {
                // A policy read failure leaves stock discovery intact; authorization still enforces its policy.
                return false;
            }
            return false;
        }
    }

    /** Optional authorization policy; enabling its profile leaves all stock login processing intact. */
    public static final class ResponseTypeFactory implements ClientPolicyExecutorProviderFactory {
        public static final String ID = "pharos-oidc-response-types";

        @Override
        public ClientPolicyExecutorProvider<?> create(KeycloakSession session) {
            return new ResponseTypes();
        }

        @Override
        public String getId() { return ID; }

        @Override
        public String getHelpText() { return "Allow authorization code and ID-token responses without access-token issuance."; }

        @Override
        public List<ProviderConfigProperty> getConfigProperties() { return List.of(); }

        @Override
        public void init(Config.Scope config) {}

        @Override
        public void postInit(KeycloakSessionFactory factory) {}

        @Override
        public void close() {}
    }

    private static final class ResponseTypes
            implements ClientPolicyExecutorProvider<ClientPolicyExecutorConfigurationRepresentation> {
        @Override
        public String getProviderId() { return ResponseTypeFactory.ID; }

        @Override
        public void executeOnEvent(ClientPolicyContext context) throws ClientPolicyException {
            if (context.getEvent() != ClientPolicyEvent.AUTHORIZATION_REQUEST) return;
            if (context instanceof AuthorizationRequestContext authorization) {
                OIDCResponseType type = authorization.getParsedResponseType();
                if (type != null && (type.hasSingleResponseType(OIDCResponseType.CODE)
                        || type.hasSingleResponseType(OIDCResponseType.ID_TOKEN)
                        || (type.hasResponseType(OIDCResponseType.CODE)
                            && type.hasResponseType(OIDCResponseType.ID_TOKEN)
                            && !type.hasResponseType(OIDCResponseType.TOKEN)
                            && !type.hasResponseType(OIDCResponseType.NONE)))) return;
            }
            throw new ClientPolicyException("unsupported_response_type", "The requested response type is not permitted.");
        }
    }

    @Override
    public int order() {
        return super.order() + 1;
    }

    @Override
    public OIDCLoginProtocol create(KeycloakSession session) {
        OIDCLoginProtocol standard = (OIDCLoginProtocol) super.create(session);
        return new Protocol(standard.getConfig()).setSession(session);
    }

    /**
     * Enables current-browser replacement in explicitly configured realms without changing standard login.
     */
    @Override
    public Object createProtocolEndpoint(KeycloakSession session, EventBuilder event) {
        if ("true".equals(session.getContext().getRealm()
                .getAttribute("pharos.browser-session-rotation.enabled"))) {
            return new BrowserProtocolService(session, event);
        }
        return super.createProtocolEndpoint(session, event);
    }

    private static final class BrowserProtocolService extends OIDCLoginProtocolService {
        private final KeycloakSession session;
        private final EventBuilder event;

        private BrowserProtocolService(KeycloakSession session, EventBuilder event) {
            super(session, event);
            this.session = session;
            this.event = event;
        }

        @Override
        public Object auth() {
            return new FreshBrowserEndpoint(session, event);
        }
    }

    private static final class FreshBrowserEndpoint extends AuthorizationEndpoint {
        private FreshBrowserEndpoint(KeycloakSession session, EventBuilder event) {
            super(session, event);
        }

        @Override
        protected AuthenticationSessionModel createAuthenticationSession(ClientModel client, String state) {
            if (!explicitBrowserLogin(session.getContext().getHttpRequest())) {
                return super.createAuthenticationSession(client, state);
            }
            var root = new AuthenticationSessionManager(session).createAuthenticationSession(realm, true);
            var authentication = root.createAuthenticationSession(client);
            session.getContext().setAuthenticationSession(authentication);
            session.getProvider(LoginFormsProvider.class).setAuthenticationSession(authentication);
            return authentication;
        }
    }

    /** Detects explicit browser reauthentication in the supported direct authorization requests. */
    private static boolean explicitBrowserLogin(HttpRequest request) {
        MultivaluedMap<String, String> parameters = switch (request.getHttpMethod()) {
            case "GET" -> request.getUri().getQueryParameters();
            case "POST" -> request.getDecodedFormParameters();
            default -> null;
        };
        if (parameters == null || parameters.containsKey("request") || parameters.containsKey("request_uri")) {
            return false;
        }
        List<String> prompts = parameters.get("prompt");
        return prompts != null && prompts.size() == 1
                && Arrays.asList(prompts.getFirst().split(" ")).contains("login");
    }

    private static final class Protocol extends OIDCLoginProtocol {
        private Protocol(OIDCProviderConfig config) {
            super(config);
        }

        @Override
        protected boolean isReAuthRequiredForKcAction(
                UserSessionModel userSession, AuthenticationSessionModel authSession) {
            if (userSession != null && UserModel.RequiredAction.UPDATE_PASSWORD.name()
                    .equals(authSession.getClientNote(Constants.KC_ACTION))) {
                RealmModel realm = authSession.getRealm();
                if ("pharos-access-qa".equals(realm.getName())
                        && realm.getPasswordPolicy().getMaxAuthAge() == 0) {
                    // A zero-age policy requires fresh authentication even within the same clock tick.
                    return true;
                }
            }
            return super.isReAuthRequiredForKcAction(userSession, authSession);
        }
    }
}
