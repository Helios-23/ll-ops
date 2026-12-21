import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.Properties;

/** Checks the installed issuer JDBC driver against an isolated current-profile password. */
public final class QaPasswordStorageJdbcTest {
    private QaPasswordStorageJdbcTest() { }

    public static void main(String[] arguments) throws Exception {
        Class.forName("org.postgresql.Driver");
        Properties properties = new Properties();
        properties.setProperty("user", "postgres");
        properties.setProperty("password", System.getenv("PHAROS_TEST_SCRAM_PASSWORD"));
        properties.setProperty("connectTimeout", "5");
        try (Connection connection = DriverManager.getConnection(System.getenv("PHAROS_TEST_JDBC_URL"), properties);
             Statement statement = connection.createStatement();
             ResultSet result = statement.executeQuery("SELECT current_setting('scram_iterations')::int, 1")) {
            if (!result.next() || result.getInt(1) != 600000 || result.getInt(2) != 1) {
                throw new AssertionError("JDBC password-storage profile validation failed");
            }
        }
        System.out.println("Issuer JDBC authenticated with the bounded 600000-iteration profile");
    }
}
