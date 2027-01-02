package io.llight.keycloak.qa;

import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.List;
import javax.net.ssl.SNIHostName;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManagerFactory;

/** Readiness over TLS 1.3 using the retained server certificate and its actual hostname. */
public final class QaManagementHealth {
    private QaManagementHealth() {}

    public static void main(String[] args) {
        try {
            if (args.length != 0) throw new IllegalArgumentException();
            String host = URI.create(System.getenv("KC_HOSTNAME")).getHost();
            if (host == null || !host.matches("[a-zA-Z0-9.-]{1,253}")) throw new IllegalArgumentException();
            Path certificate = Path.of(System.getenv("KC_HTTPS_CERTIFICATE_FILE"));
            if (!certificate.isAbsolute() || Files.isSymbolicLink(certificate)
                    || !Files.isRegularFile(certificate) || Files.size(certificate) > 65536) {
                throw new IllegalArgumentException();
            }
            KeyStore roots = KeyStore.getInstance(KeyStore.getDefaultType());
            roots.load(null, null);
            try (var input = Files.newInputStream(certificate)) {
                int index = 0;
                for (var item : CertificateFactory.getInstance("X.509").generateCertificates(input)) {
                    ((X509Certificate) item).checkValidity();
                    roots.setCertificateEntry("retained-" + index++, item);
                }
                if (index == 0 || index > 16) throw new IllegalArgumentException();
            }
            TrustManagerFactory trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            trust.init(roots);
            SSLContext context = SSLContext.getInstance("TLSv1.3");
            context.init(null, trust.getTrustManagers(), null);
            try (Socket tcp = new Socket()) {
                tcp.connect(new InetSocketAddress("127.0.0.1", 9000), 3000);
                try (SSLSocket tls = (SSLSocket) context.getSocketFactory().createSocket(tcp, host, 9000, true)) {
                    SSLParameters parameters = tls.getSSLParameters();
                    parameters.setProtocols(new String[] {"TLSv1.3"});
                    parameters.setEndpointIdentificationAlgorithm("HTTPS");
                    parameters.setServerNames(List.of(new SNIHostName(host)));
                    tls.setSSLParameters(parameters);
                    tls.setSoTimeout(3000);
                    tls.startHandshake();
                    String request = "GET /health/ready HTTP/1.1\r\nHost: " + host + "\r\nConnection: close\r\n\r\n";
                    tls.getOutputStream().write(request.getBytes(StandardCharsets.US_ASCII));
                    tls.getOutputStream().flush();
                    byte[] bytes = tls.getInputStream().readNBytes(8193);
                    String reply = new String(bytes, StandardCharsets.US_ASCII);
                    if (bytes.length > 8192 || !reply.startsWith("HTTP/1.1 200 ")
                            || !reply.replaceAll("\\s+", "").contains("\"status\":\"UP\"")) {
                        throw new IllegalStateException();
                    }
                }
            }
        } catch (Exception error) {
            System.exit(1);
        }
    }
}
