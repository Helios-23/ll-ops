package io.llight.keycloak.qa;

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
