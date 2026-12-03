/* SPDX-License-Identifier: LGPL-2.1-or-later */
#include "client-extension.h"

#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sysexits.h>
#include <unistd.h>

/* runuser forwards this status to the provisioned-case runner. */
#define CHECK_TARGET(condition) G_STMT_START { \
  if (!(condition)) { \
    g_printerr ("Target mismatch at %s:%d: %s\n", __FILE__, __LINE__, #condition); \
    exit (EX_DATAERR); \
  } \
} G_STMT_END

static void
check_target_error (const GError *error)
{
  check_resource_error (error);
  if (error != NULL)
    {
      g_printerr ("Unexpected library error: %s\n", error->message);
      exit (EX_DATAERR);
    }
}

static void
check_target_string (const char *actual, const char *expected)
{
  if (g_strcmp0 (actual, expected) != 0)
    {
      g_printerr ("Expected '%s', got '%s'\n", expected, actual != NULL ? actual : "(null)");
      exit (EX_DATAERR);
    }
}

static FlatpakInstallation *
installation (const char *scope)
{
  GError *error = NULL;
  FlatpakInstallation *result;
  if (strcmp (scope, "user") == 0)
    result = CALL_API (flatpak_installation_new_user, NULL, &error);
  else if (strcmp (scope, "system") == 0)
    result = CALL_API (flatpak_installation_new_system, NULL, &error);
  else
    result = CALL_API (flatpak_installation_new_system_with_id, scope, NULL, &error);
  check_target_error (error);
  CHECK_TARGET (result != NULL);
  CHECK_TARGET (CALL_API (flatpak_installation_get_is_user, result) ==
                (strcmp (scope, "user") == 0));
  if (strcmp (scope, "blackbox-ci") == 0)
    check_target_string (CALL_API (flatpak_installation_get_id, result), scope);
  return result;
}

static void
assert_ref (FlatpakInstallation *inst, const char *ref, const char *commit)
{
  GError *error = NULL;
  g_autoptr(FlatpakRef) parsed = CALL_API (flatpak_ref_parse, ref, &error);
  check_target_error (error);
  CHECK_TARGET (parsed != NULL);
  g_autoptr(FlatpakInstalledRef) installed = CALL_API (
    flatpak_installation_get_installed_ref, inst,
    CALL_API (flatpak_ref_get_kind, parsed), CALL_API (flatpak_ref_get_name, parsed),
    CALL_API (flatpak_ref_get_arch, parsed), CALL_API (flatpak_ref_get_branch, parsed),
    NULL, &error);
  if (strcmp (commit, "-") == 0)
    {
      check_resource_error (error);
      CHECK_TARGET (installed == NULL);
      CHECK_TARGET (g_error_matches (error, FLATPAK_ERROR, FLATPAK_ERROR_NOT_INSTALLED));
      g_clear_error (&error);
    }
  else
    {
      check_target_error (error);
      CHECK_TARGET (installed != NULL);
      check_target_string (CALL_API (flatpak_ref_get_commit, FLATPAK_REF (installed)), commit);
    }
}

static gboolean
ready (FlatpakTransaction *transaction, gpointer data)
{
  (void) transaction;
  (void) data;
  return TRUE;
}

static void
add_operation (FlatpakTransaction *tx, const char *op, const char *ref)
{
  GError *error = NULL;
  gboolean added;
  if (strcmp (op, "install") == 0)
    added = CALL_API (flatpak_transaction_add_install, tx, "fixture", ref, NULL, &error);
  else if (strcmp (op, "update") == 0)
    added = CALL_API (flatpak_transaction_add_update, tx, ref, NULL, NULL, &error);
  else
    added = CALL_API (flatpak_transaction_add_uninstall, tx, ref, &error);
  check_target_error (error);
  CHECK_TARGET (added);
  g_signal_connect (tx, "ready", G_CALLBACK (ready), NULL);
}

/* This separate fixture records real polkit callbacks, rejecting every request.
 * It never calls libflatpak or supplies credentials. */
static GSubprocess *
start_agent (const char *agent, GDataInputStream **output)
{
  GError *error = NULL;
  g_autofree char *pid = g_strdup_printf ("%d", (int) getpid ());
  GSubprocess *process = g_subprocess_new (G_SUBPROCESS_FLAGS_STDOUT_PIPE, &error,
                                         agent, pid, NULL);
  g_assert_no_error (error);
  *output = g_data_input_stream_new (g_subprocess_get_stdout_pipe (process));
  g_autofree char *line = g_data_input_stream_read_line (*output, NULL, NULL, &error);
  g_assert_no_error (error);
  g_assert_cmpstr (line, ==, "READY");
  return process;
}

static gboolean
stop_agent (GSubprocess *process, GDataInputStream *output, gboolean silent)
{
  GError *error = NULL;
  guint requests = 0;
  gboolean wrong_action = FALSE;
  g_subprocess_send_signal (process, SIGTERM);
  for (;;)
    {
      g_autofree char *line = g_data_input_stream_read_line (output, NULL, NULL, &error);
      g_assert_no_error (error);
      if (line == NULL)
        break;
      g_assert_true (g_str_has_prefix (line, "REQUEST "));
      if (!g_str_has_prefix (line, "REQUEST org.freedesktop.Flatpak."))
        wrong_action = TRUE;
      g_print ("polkit-%s\n", line);
      requests++;
    }
  g_assert_true (g_subprocess_wait (process, NULL, &error));
  g_assert_no_error (error);
  g_assert_true (g_subprocess_get_if_signaled (process) &&
                 g_subprocess_get_term_sig (process) == SIGTERM);
  g_print ("polkit-request-count %u no-interaction=%d\n", requests, silent);
  return !wrong_action && (silent ? requests == 0 : requests > 0);
}

static gboolean
permission_denied (const GError *error)
{
  return g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_ACCESS_DENIED) ||
    g_error_matches (error, FLATPAK_ERROR, FLATPAK_ERROR_PERMISSION_DENIED);
}

typedef struct {
  const char *ref;
  gboolean seen;
  gboolean mismatch;
  GError *resource_error;
} AuthorizationFailure;

static gboolean
authorization_error (FlatpakTransaction *tx, FlatpakTransactionOperation *operation,
                     const GError *error, FlatpakTransactionErrorDetails details,
                     AuthorizationFailure *failure)
{
  (void) tx; (void) details;
  TRACE_SIGNAL (FlatpakTransaction, "operation-error");
  if (operation == NULL ||
      g_strcmp0 (CALL_API (flatpak_transaction_operation_get_ref, operation), failure->ref) != 0 ||
      !permission_denied (error))
    failure->mismatch = TRUE;
  failure->seen = TRUE;
  if (error != NULL)
    {
      if (failure->resource_error == NULL && is_resource_error (error))
        failure->resource_error = g_error_copy (error);
      g_print ("authorization-operation-error %s %d\n", g_quark_to_string (error->domain), error->code);
    }
  return FALSE;
}

int blackbox_multiuser_main (int argc, char **argv);

int
blackbox_multiuser_main (int argc, char **argv)
{
  if (argc < 5 || strcmp (argv[1], "multiuser") != 0)
    return -1;
  g_assert_cmpuint (getuid (), ==, strtoul (argv[2], NULL, 10));
  g_assert_cmpuint (geteuid (), ==, getuid ());
  g_assert_cmpuint (getuid (), !=, 0);
  const char *op = argv[3];
  g_autoptr(FlatpakInstallation) inst = installation (argv[4]);
  GError *error = NULL;

  if (strcmp (op, "remote-snapshot") == 0)
    {
      g_autoptr(GPtrArray) remotes = CALL_API (flatpak_installation_list_remotes, inst, NULL, &error);
      check_target_error (error);
      CHECK_TARGET (remotes != NULL);
      for (guint i = 0; i < remotes->len; i++)
        {
          FlatpakRemote *remote = g_ptr_array_index (remotes, i);
          g_autofree char *url = CALL_API (flatpak_remote_get_url, remote);
          g_print ("remote %s %s\n", CALL_API (flatpak_remote_get_name, remote), url);
        }
    }
  else if (strcmp (op, "remote-add") == 0)
    {
      g_assert_cmpint (argc, ==, 6);
      g_autoptr(FlatpakRemote) remote = CALL_API (flatpak_remote_new, "fixture");
      CALL_API (flatpak_remote_set_url, remote, argv[5]);
      CALL_API (flatpak_remote_set_gpg_verify, remote, FALSE);
      gboolean added = CALL_API (flatpak_installation_add_remote, inst, remote, FALSE, NULL, &error);
      check_target_error (error);
      CHECK_TARGET (added);
    }
  else if (strcmp (op, "remote-modify") == 0 || strcmp (op, "remote-query") == 0)
    {
      g_assert_cmpint (argc, ==, 6);
      g_autoptr(FlatpakRemote) remote = CALL_API (
        flatpak_installation_get_remote_by_name, inst, "fixture", NULL, &error);
      check_target_error (error);
      CHECK_TARGET (remote != NULL);
      if (strcmp (op, "remote-modify") == 0)
        {
          CALL_API (flatpak_remote_set_url, remote, argv[5]);
          gboolean modified = CALL_API (flatpak_installation_modify_remote, inst, remote, NULL, &error);
          check_target_error (error);
          CHECK_TARGET (modified);
        }
      else
        {
          g_autofree char *url = CALL_API (flatpak_remote_get_url, remote);
          check_target_string (url, argv[5]);
        }
    }
  else if (strcmp (op, "remote-remove") == 0)
    {
      gboolean removed = CALL_API (flatpak_installation_remove_remote, inst, "fixture", NULL, &error);
      check_target_error (error);
      CHECK_TARGET (removed);
    }
  else if (strcmp (op, "expect") == 0)
    {
      g_assert_cmpint (argc, ==, 9);
      assert_ref (inst, argv[5], argv[6]);
      assert_ref (inst, argv[7], argv[8]);
      g_autoptr(GPtrArray) refs = CALL_API (flatpak_installation_list_installed_refs, inst, NULL, &error);
      check_target_error (error);
      CHECK_TARGET (refs != NULL);
      size_t expected_refs = (strcmp (argv[6], "-") != 0) + (strcmp (argv[8], "-") != 0);
      CHECK_TARGET (refs->len == expected_refs);
    }
  else if (strcmp (op, "config-set") == 0 || strcmp (op, "config-check") == 0)
    {
      g_assert_cmpint (argc, ==, 6);
      if (strcmp (op, "config-set") == 0)
        {
          gboolean changed = CALL_API (flatpak_installation_set_config_sync, inst, "languages",
                                       argv[5], NULL, &error);
          check_target_error (error);
          CHECK_TARGET (changed);
        }
      else
        {
          g_autofree char *value = CALL_API (flatpak_installation_get_config, inst, "languages", NULL, &error);
          check_target_error (error);
          check_target_string (value, argv[5]);
        }
    }
  else if (g_str_has_prefix (op, "auth-"))
    {
      g_assert_cmpint (argc, ==, 9);
      gboolean inherited = strcmp (argv[5], "true") == 0;
      gboolean silent = inherited;
      CALL_API (flatpak_installation_set_no_interaction, inst, inherited);
      CHECK_TARGET (CALL_API (flatpak_installation_get_no_interaction, inst) == inherited);
      g_autoptr(FlatpakTransaction) tx = NULL;
      AuthorizationFailure failure = { .ref = argv[7] };
      if (strcmp (op, "auth-transaction") == 0)
        {
          tx = CALL_API (flatpak_transaction_new_for_installation, inst, NULL, &error);
          check_target_error (error);
          CHECK_TARGET (tx != NULL);
          CHECK_TARGET (CALL_API (flatpak_transaction_get_no_interaction, tx) == inherited);
          if (strcmp (argv[6], "inherit") != 0)
            {
              silent = strcmp (argv[6], "true") == 0;
              CALL_API (flatpak_transaction_set_no_interaction, tx, silent);
              CHECK_TARGET (CALL_API (flatpak_transaction_get_no_interaction, tx) == silent);
            }
          add_operation (tx, "uninstall", argv[7]);
          g_signal_connect (tx, "operation-error", G_CALLBACK (authorization_error), &failure);
        }
      g_autoptr(GDataInputStream) output = NULL;
      g_autoptr(GSubprocess) agent = start_agent (argv[8], &output);
      gboolean result = tx != NULL ? CALL_API (flatpak_transaction_run, tx, NULL, &error) :
        CALL_API (flatpak_installation_set_config_sync, inst, "languages", "fr", NULL, &error);
      gboolean requests_match = stop_agent (agent, output, silent);
      check_resource_error (failure.resource_error);
      check_resource_error (error);
      CHECK_TARGET (requests_match);
      CHECK_TARGET (!failure.mismatch);
      CHECK_TARGET (!result && error != NULL);
      g_printerr ("expected authorization failure: %s\n", error->message);
      CHECK_TARGET (permission_denied (error) ||
                     (failure.seen && g_error_matches (error, FLATPAK_ERROR, FLATPAK_ERROR_ABORTED)));
      g_clear_error (&error);
    }
  else if (strcmp (op, "install") == 0 || strcmp (op, "update") == 0 || strcmp (op, "uninstall") == 0)
    {
      g_assert_cmpint (argc, ==, 6);
      g_autoptr(FlatpakTransaction) tx = CALL_API (flatpak_transaction_new_for_installation, inst, NULL, &error);
      check_target_error (error);
      CHECK_TARGET (tx != NULL);
      CALL_API (flatpak_transaction_set_no_interaction, tx, TRUE);
      add_operation (tx, op, argv[5]);
      gboolean result = CALL_API (flatpak_transaction_run, tx, NULL, &error);
      if (error != NULL)
        g_printerr ("system transaction: %s\n", error->message);
      check_target_error (error);
      CHECK_TARGET (result);
    }
  else
    g_assert_not_reached ();
  g_print ("PASS multiuser %s\n", op);
  return 0;
}
