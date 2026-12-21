/*
 * Local initialization helper for the Bigtable emulator used by
 * storage-service. Compiled into the storage-service image and run by the
 * storage-service entrypoint before the server starts.
 */

package org.signal.storageservice;

import com.google.cloud.bigtable.admin.v2.BigtableTableAdminClient;
import com.google.cloud.bigtable.admin.v2.BigtableTableAdminSettings;
import com.google.cloud.bigtable.admin.v2.models.CreateTableRequest;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

public final class BigtableInit {

  private BigtableInit() {
  }

  private static String env(final String name, final String defaultValue) {
    final String value = System.getenv(name);
    return value == null || value.isBlank() ? defaultValue : value;
  }

  public static void main(final String[] args) throws Exception {
    final String projectId = env("BIGTABLE_PROJECT_ID", "local-project");
    final String instanceId = env("BIGTABLE_INSTANCE_ID", "local-instance");
    final Map<String, String> tables = new LinkedHashMap<>();
    tables.put(env("BIGTABLE_CONTACT_MANIFESTS_TABLE", "contact-manifests"), "m");
    tables.put(env("BIGTABLE_CONTACTS_TABLE", "contacts"), "c");
    tables.put(env("BIGTABLE_GROUPS_TABLE", "groups"), "g");
    tables.put(env("BIGTABLE_GROUP_LOGS_TABLE", "group-logs"), "l");

    final long deadline = System.currentTimeMillis() + 90_000L;
    Exception lastError = null;
    while (System.currentTimeMillis() < deadline) {
      try (BigtableTableAdminClient adminClient = BigtableTableAdminClient.create(
          BigtableTableAdminSettings.newBuilder()
              .setProjectId(projectId)
              .setInstanceId(instanceId)
              .build())) {
        final List<String> existing = adminClient.listTables();
        for (Map.Entry<String, String> entry : tables.entrySet()) {
          final String tableId = entry.getKey();
          if (existing.contains(tableId)) {
            continue;
          }
          try {
            adminClient.createTable(CreateTableRequest.of(tableId).addFamily(entry.getValue()));
            System.out.println("created table " + tableId + " family " + entry.getValue());
          } catch (RuntimeException e) {
            final String message = String.valueOf(e.getMessage()).toLowerCase();
            if (!message.contains("exists")) {
              throw e;
            }
          }
        }
        System.out.println("bigtable emulator ready: " + tables.keySet());
        return;
      } catch (Exception e) {
        lastError = e;
        System.out.println("waiting for bigtable emulator: " + e);
        Thread.sleep(2000L);
      }
    }
    throw new RuntimeException("bigtable emulator did not become ready", lastError);
  }
}
