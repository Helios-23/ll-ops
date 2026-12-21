package io.llight.keycloak.qa;

import java.util.Arrays;
import java.util.List;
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

/** Keeps the standard OIDC implementation and enforces the QA password-change freshness policy. */
public final class QaPasswordReauthenticationFactory extends OIDCLoginProtocolFactory {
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
