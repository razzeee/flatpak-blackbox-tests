/* SPDX-License-Identifier: LGPL-2.1-or-later */
#include "client-extension.h"
#include <signal.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sysexits.h>

static void
check_fixture_error (GError *error)
{
  if (error != NULL)
    {
      g_printerr ("Authentication fixture failed: %s\n", error->message);
      exit (EX_SOFTWARE);
    }
}

static char *
fixture_text (GBytes *bytes)
{
  size_t size;
  const char *data = g_bytes_get_data (bytes, &size);
  return size == 0 ? g_strdup ("") : g_utf8_make_valid (data, size);
}

static void
check_transaction_result (gboolean result, gboolean expected, const GError *error)
{
  check_resource_error (error);
  g_assert_cmpint (result, ==, expected);
  if (expected)
    g_assert_no_error (error);
  else
    g_assert_nonnull (error);
}

static void
collect_authenticator (GSubprocess *service, char **output, char **diagnostic)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(GBytes) out = NULL, err = NULL;
  g_subprocess_communicate (service, NULL, NULL, &out, &err, &error);
  check_fixture_error (error);
  *output = fixture_text (out);
  *diagnostic = fixture_text (err);
}

int blackbox_auth_main (int argc, char **argv);

typedef struct
{
  const char *mode;
  const char *ref;
  const char *commit;
  FlatpakTransaction *transaction;
  GThread *thread;
  guint id;
  unsigned int pre, start, done, ready;
  unsigned int install;
  FlatpakInstallation *installation;
  const char *candidate, *candidate_commit, *runtime_ref, *parent, *remote_url, *cli;
  GSubprocess *service;
} Auth;

static void
check_thread (Auth *a)
{
  g_assert_true (a->thread == g_thread_self ());
}

/* Run after the start handler has returned TRUE, while the request is active. */
static gboolean
complete_interaction (gpointer data)
{
  Auth *a = data;
  check_thread (a);
  g_assert_cmpuint (a->start, ==, 1);
  g_assert_cmpuint (a->done, ==, 0);
  g_assert_cmpuint (a->ready, ==, 0);
  if (strcmp (a->mode, "web-abort") == 0)
    CALL_API (flatpak_transaction_abort_webflow, a->transaction, a->id);
  else
    CALL_API (flatpak_transaction_complete_basic_auth, a->transaction, a->id,
              strcmp (a->mode, "basic-abort") == 0 ? NULL : "blackbox",
              strcmp (a->mode, "basic-wrong") == 0 ? "wrong" : "test-password", NULL);
  return G_SOURCE_REMOVE;
}

static void
schedule_completion (Auth *a)
{
  g_autoptr(GSource) source = g_idle_source_new ();
  g_source_set_callback (source, complete_interaction, a, NULL);
  g_source_attach (source, g_main_context_get_thread_default ());
}

static gboolean
pre_auth (FlatpakTransaction *tx, Auth *a)
{
  GList *ops = CALL_API (flatpak_transaction_get_operations, tx);
  TRACE_SIGNAL (FlatpakTransaction, "ready-pre-auth");
  check_thread (a);
  g_assert_cmpuint (++a->pre, ==, 1);
  size_t protected_count = 0;
  g_assert_cmpuint (g_list_length (ops), <=, a->candidate ? 3 : 1);
  for (GList *l = ops; l != NULL; l = l->next)
    {
      const char *ref = CALL_API (flatpak_transaction_operation_get_ref, l->data);
      if (strcmp (ref, a->ref) == 0)
        {
          protected_count++;
          g_assert_cmpstr (CALL_API (flatpak_transaction_operation_get_commit, l->data), ==, a->commit);
          g_assert_true (CALL_API (flatpak_transaction_operation_get_requires_authentication, l->data));
        }
      else
        {
          g_assert_nonnull (a->candidate);
          g_assert_true (strcmp (ref, a->candidate) == 0 || strcmp (ref, a->runtime_ref) == 0);
          g_assert_false (CALL_API (flatpak_transaction_operation_get_requires_authentication, l->data));
        }
    }
  g_assert_cmpuint (protected_count, ==, 1);
  g_list_free_full (ops, g_object_unref);
  return strcmp (a->mode, "pre-abort") != 0;
}

static gboolean
ready (FlatpakTransaction *tx, Auth *a)
{
  GList *ops = CALL_API (flatpak_transaction_get_operations, tx);
  TRACE_SIGNAL (FlatpakTransaction, "ready");
  check_thread (a);
  g_assert_cmpuint (a->start, ==, 1);
  g_assert_cmpuint (++a->ready, ==, 1);
  size_t protected_count = 0;
  g_assert_cmpuint (g_list_length (ops), <=, a->candidate ? 3 : 1);
  for (GList *l = ops; l != NULL; l = l->next)
    {
      const char *ref = CALL_API (flatpak_transaction_operation_get_ref, l->data);
      if (strcmp (ref, a->ref) == 0)
        {
          protected_count++;
          g_assert_cmpstr (CALL_API (flatpak_transaction_operation_get_commit, l->data), ==, a->commit);
        }
      else
        {
          g_assert_nonnull (a->candidate);
          g_assert_true (strcmp (ref, a->candidate) == 0 || strcmp (ref, a->runtime_ref) == 0);
        }
      g_assert_false (CALL_API (flatpak_transaction_operation_get_requires_authentication, l->data));
    }
  g_assert_cmpuint (protected_count, ==, 1);
  g_list_free_full (ops, g_object_unref);
  return TRUE;
}

static gboolean
basic (FlatpakTransaction *tx, const char *remote, const char *realm,
       GVariant *options, guint id, Auth *a)
{
  (void) tx;
  TRACE_SIGNAL (FlatpakTransaction, "basic-auth-start");
  check_thread (a);
  g_assert_cmpuint (a->pre, ==, 1);
  g_assert_cmpuint (++a->start, ==, 1);
  g_assert_cmpstr (remote, ==, "fixture");
  g_assert_cmpstr (realm, ==, "Blackbox protected runtime");
  g_assert_true (g_variant_is_of_type (options, G_VARIANT_TYPE_VARDICT));
  a->id = id;
  if (strcmp (a->mode, "basic-decline") == 0)
    return FALSE;
  schedule_completion (a);
  return TRUE;
}

static gboolean
webflow (FlatpakTransaction *tx, const char *remote, const char *url,
         GVariant *options, guint id, Auth *a)
{
  (void) tx;
  TRACE_SIGNAL (FlatpakTransaction, "webflow-start");
  check_thread (a);
  g_assert_cmpuint (a->pre, ==, 1);
  g_assert_cmpuint (++a->start, ==, 1);
  g_assert_cmpstr (remote, ==, "fixture");
  g_assert_true (g_variant_is_of_type (options, G_VARIANT_TYPE_VARDICT));
  g_assert_true (g_str_has_prefix (url, "http://127.0.0.1:"));
  a->id = id;
  if (strcmp (a->mode, "web-decline") == 0)
    return FALSE;
  if (strcmp (a->mode, "web-abort") == 0)
    schedule_completion (a);
  else
    {
      g_autoptr(GError) error = NULL;
      g_autoptr(GUri) uri = g_uri_parse (url, G_URI_FLAGS_NONE, &error);
      g_autoptr(GSocketClient) client = g_socket_client_new ();
      g_autoptr(GSocketConnection) connection = NULL;
      g_autofree char *request = NULL;
      g_assert_no_error (error);
      connection = g_socket_client_connect_to_host (client, g_uri_get_host (uri),
                                                    g_uri_get_port (uri), NULL, &error);
      check_resource_error (error);
      g_assert_no_error (error);
      request = g_strdup_printf ("GET %s HTTP/1.0\r\nAuthorization: Bearer %s\r\n\r\n",
                                 g_uri_get_path (uri),
                                 strcmp (a->mode, "web-wrong") == 0 ? "wrong" : "test-password");
      gboolean written = g_output_stream_write_all (g_io_stream_get_output_stream (G_IO_STREAM (connection)),
                                                    request, strlen (request), NULL, NULL, &error);
      check_resource_error (error);
      g_assert_true (written);
      g_assert_no_error (error);
    }
  return TRUE;
}

static void
web_done (FlatpakTransaction *tx, GVariant *options, guint id, Auth *a)
{
  (void) tx;
  TRACE_SIGNAL (FlatpakTransaction, "webflow-done");
  check_thread (a);
  g_assert_true (g_variant_is_of_type (options, G_VARIANT_TYPE_VARDICT));
  g_assert_cmpuint (a->start, ==, 1);
  g_assert_cmpuint (id, ==, a->id);
  g_assert_cmpuint (++a->done, ==, 1);
}

static void
install_required (FlatpakTransaction *tx, const char *remote, const char *ref, Auth *a)
{
  TRACE_SIGNAL (FlatpakTransaction, "install-authenticator");
  check_thread (a);
  g_assert_true (tx == a->transaction);
  g_assert_cmpstr (remote, ==, "fixture");
  g_assert_cmpstr (ref, ==, a->ref);
  g_assert_cmpuint (++a->start, ==, 1);
  /* Decline by returning without installing the suggested app. */
}

static gboolean
accept_install (FlatpakTransaction *tx, gpointer data)
{
  (void) tx;
  (void) data;
  return TRUE;
}

static void
install_authenticator (FlatpakTransaction *tx, const char *remote, const char *ref, Auth *a)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(FlatpakTransaction) install = NULL;
  g_autoptr(FlatpakInstalledRef) installed = NULL;
  g_autoptr(GDBusConnection) bus = NULL;
  g_auto(GStrv) parts = g_strsplit (ref, "/", -1);
  int64_t deadline;
  gboolean owned = FALSE;

  TRACE_SIGNAL (FlatpakTransaction, "install-authenticator");
  check_thread (a);
  g_assert_true (tx == a->transaction);
  g_assert_cmpstr (remote, ==, "fixture");
  g_assert_cmpstr (ref, ==, a->candidate);
  g_assert_cmpuint (++a->install, ==, 1);
  installed = CALL_API (flatpak_installation_get_installed_ref, a->installation,
                       FLATPAK_REF_KIND_APP, parts[1], parts[2], parts[3], NULL, &error);
  check_resource_error (error);
  g_assert_null (installed);
  g_assert_error (error, FLATPAK_ERROR, FLATPAK_ERROR_NOT_INSTALLED);
  g_clear_error (&error);
  install = CALL_API (flatpak_transaction_new_for_installation, a->installation, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  g_signal_connect (install, "ready", G_CALLBACK (accept_install), NULL);
  gboolean added = CALL_API (flatpak_transaction_add_install, install, remote, ref, NULL, &error);
  check_transaction_result (added, TRUE, error);
  gboolean completed = CALL_API (flatpak_transaction_run, install, NULL, &error);
  check_transaction_result (completed, TRUE, error);
  installed = CALL_API (flatpak_installation_get_installed_ref, a->installation,
                       FLATPAK_REF_KIND_APP, parts[1], parts[2], parts[3], NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  g_assert_cmpstr (CALL_API (flatpak_ref_get_commit, FLATPAK_REF (installed)), ==,
                  a->candidate_commit);

  /* Launch only the newly installed app through the target's public CLI. The
   * service implementation is an independently prepared fixture, not a host
   * replacement that could satisfy authentication without installing the app. */
  a->service = g_subprocess_new (G_SUBPROCESS_FLAGS_STDOUT_PIPE | G_SUBPROCESS_FLAGS_STDERR_PIPE,
                               &error, a->cli, "run", "--user", "--die-with-parent",
                               a->candidate, "basic",
                               a->ref, a->commit, a->parent, a->remote_url, NULL);
  check_fixture_error (error);
  bus = g_bus_get_sync (G_BUS_TYPE_SESSION, NULL, &error);
  check_fixture_error (error);
  deadline = g_get_monotonic_time () + 10 * G_TIME_SPAN_SECOND;
  while (!owned && g_get_monotonic_time () < deadline)
    {
      g_autoptr(GVariant) reply = g_dbus_connection_call_sync (
          bus, "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
          "NameHasOwner", g_variant_new ("(s)", "org.flatpak.BlackboxAuthenticator"),
          G_VARIANT_TYPE ("(b)"), G_DBUS_CALL_FLAGS_NONE, 1000, NULL, &error);
      check_fixture_error (error);
      g_variant_get (reply, "(b)", &owned);
      if (g_subprocess_get_identifier (a->service) == NULL)
        break;
      if (!owned)
        g_usleep (20000);
    }
  if (!owned)
    {
      g_autofree char *output = NULL;
      g_autofree char *diagnostic = NULL;
      gboolean timed_out = g_subprocess_get_identifier (a->service) != NULL;
      if (timed_out)
        g_subprocess_force_exit (a->service);
      collect_authenticator (a->service, &output, &diagnostic);
      g_printerr ("installed authenticator failed to start: %s %s\n", output, diagnostic);
      if (timed_out)
        exit (EX_SOFTWARE);
      if (g_subprocess_get_if_signaled (a->service))
        {
          int sig = g_subprocess_get_term_sig (a->service);
          exit (sig == SIGHUP || sig == SIGINT || sig == SIGTERM || sig == SIGKILL ||
                sig == SIGALRM || sig == SIGXCPU || sig == SIGXFSZ ? EX_SOFTWARE : EX_DATAERR);
        }
      if (g_subprocess_get_exit_status (a->service) == EX_SOFTWARE)
        exit (EX_SOFTWARE);
      exit (EX_DATAERR);
    }
}

static void
required_authenticator (const char *protected_ref, const char *candidate)
{
  g_autoptr(GError) error = NULL;
  g_autoptr(FlatpakInstallation) installation =
    CALL_API (flatpak_installation_new_user, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  g_autoptr(FlatpakTransaction) tx = CALL_API (
      flatpak_transaction_new_for_installation, installation, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  Auth a = { .ref = candidate, .transaction = tx, .thread = g_thread_self () };
  g_signal_connect (tx, "install-authenticator", G_CALLBACK (install_required), &a);
  gboolean added = CALL_API (flatpak_transaction_add_install,
                             tx, "fixture", protected_ref, NULL, &error);
  check_transaction_result (added, TRUE, error);
  gboolean completed = CALL_API (flatpak_transaction_run, tx, NULL, &error);
  check_transaction_result (completed, FALSE, error);
  g_assert_cmpuint (a.start, ==, 1);
  g_clear_error (&error);
  g_autoptr(GPtrArray) installed = CALL_API (
      flatpak_installation_list_installed_refs, installation, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  g_assert_cmpuint (installed->len, ==, 0);
  g_print ("auth-install-declined\n");
}

int
blackbox_auth_main (int argc, char **argv)
{
  if (argc >= 2 && strcmp (argv[1], "auth-install-required") == 0)
    {
      g_assert_cmpint (argc, ==, 4);
      required_authenticator (argv[2], argv[3]);
      return 0;
    }
  g_autoptr(GError) error = NULL;
  g_autoptr(FlatpakInstallation) installation = NULL;
  g_autoptr(FlatpakTransaction) tx = NULL;
  gboolean result, success;
  Auth a = { 0 };
  gboolean installing = argc >= 2 && strcmp (argv[1], "auth-install-success") == 0;
  if (argc < 2 || (strcmp (argv[1], "auth-run") != 0 && !installing))
    return -1;
  g_assert_cmpint (argc, ==, installing ? 11 : 6);
  a.mode = argv[2]; a.ref = argv[3]; a.commit = argv[4]; a.thread = g_thread_self ();
  installation = CALL_API (flatpak_installation_new_user, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  tx = CALL_API (flatpak_transaction_new_for_installation, installation, NULL, &error);
  check_resource_error (error);
  g_assert_no_error (error);
  a.transaction = tx;
  if (installing)
    {
      a.installation = installation;
      a.parent = argv[5];
      a.candidate = argv[6];
      a.candidate_commit = argv[7];
      a.remote_url = argv[8];
      a.cli = argv[9];
      a.runtime_ref = argv[10];
      g_signal_connect (tx, "install-authenticator", G_CALLBACK (install_authenticator), &a);
    }
  g_assert_null (CALL_API (flatpak_transaction_get_parent_window, tx));
  CALL_API (flatpak_transaction_set_parent_window, tx, argv[5]);
  g_assert_cmpstr (CALL_API (flatpak_transaction_get_parent_window, tx), ==, argv[5]);
  g_signal_connect (tx, "ready-pre-auth", G_CALLBACK (pre_auth), &a);
  g_signal_connect (tx, "ready", G_CALLBACK (ready), &a);
  g_signal_connect (tx, "basic-auth-start", G_CALLBACK (basic), &a);
  g_signal_connect (tx, "webflow-start", G_CALLBACK (webflow), &a);
  g_signal_connect (tx, "webflow-done", G_CALLBACK (web_done), &a);
  gboolean added = CALL_API (flatpak_transaction_add_install, tx, "fixture", a.ref, NULL, &error);
  check_transaction_result (added, TRUE, error);
  result = CALL_API (flatpak_transaction_run, tx, NULL, &error);
  gboolean no_reply = g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_NO_REPLY);
  if (!no_reply)
    check_resource_error (error);
  if (installing && a.service != NULL)
    {
      g_autofree char *output = NULL;
      g_autofree char *diagnostic = NULL;
      gboolean exited = g_subprocess_get_identifier (a.service) == NULL;
      if (!exited)
        g_subprocess_force_exit (a.service);
      collect_authenticator (a.service, &output, &diagnostic);
      if (exited || !g_subprocess_get_if_signaled (a.service) ||
          g_subprocess_get_term_sig (a.service) != SIGKILL)
        {
          g_printerr ("installed authenticator exited: %s %s\n", output, diagnostic);
          exit (g_subprocess_get_if_exited (a.service) &&
                g_subprocess_get_exit_status (a.service) == EX_DATAERR ? EX_DATAERR : EX_SOFTWARE);
        }
      if (no_reply)
        check_resource_error (error);
      g_assert_nonnull (strstr (output, "service-ready\n"));
      g_assert_nonnull (strstr (output, "response 0\n"));
      g_print ("%s", output);
      g_clear_object (&a.service);
    }
  success = strcmp (a.mode, "basic") == 0 || strcmp (a.mode, "web") == 0;
  if (no_reply)
    {
      g_printerr ("No authenticator reply: %s\n", error->message);
      exit (EX_PROTOCOL);
    }
  check_transaction_result (result, success, error);
  g_assert_cmpuint (a.pre, ==, 1);
  g_assert_cmpuint (a.start, ==, strcmp (a.mode, "pre-abort") != 0);
  g_assert_cmpuint (a.ready, ==, success);
  if (strcmp (a.mode, "web") == 0 || strcmp (a.mode, "web-wrong") == 0)
    g_assert_cmpuint (a.done, ==, 1);
  if (installing)
    g_assert_cmpuint (a.install, ==, 1);
  g_print ("auth-result\t%d\n", result);
  return 0;
}
