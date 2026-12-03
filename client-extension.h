/* SPDX-License-Identifier: LGPL-2.1-or-later */
#ifndef BLACKBOX_CLIENT_EXTENSION_H
#define BLACKBOX_CLIENT_EXTENSION_H

#include <flatpak.h>
#include <stdlib.h>
#include <sysexits.h>

static inline gboolean
is_resource_error (const GError *error)
{
  return g_error_matches (error, FLATPAK_ERROR, FLATPAK_ERROR_OUT_OF_SPACE) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_NO_MEMORY) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_LIMITS_EXCEEDED) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_NO_REPLY) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_DISCONNECTED) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_NAME_HAS_NO_OWNER) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_SERVICE_UNKNOWN) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_TIMEOUT) ||
    g_error_matches (error, G_DBUS_ERROR, G_DBUS_ERROR_TIMED_OUT) ||
    g_error_matches (error, G_IO_ERROR, G_IO_ERROR_CLOSED) ||
    g_error_matches (error, G_IO_ERROR, G_IO_ERROR_CONNECTION_CLOSED) ||
    g_error_matches (error, G_IO_ERROR, G_IO_ERROR_NO_SPACE) ||
    g_error_matches (error, G_IO_ERROR, G_IO_ERROR_TOO_MANY_OPEN_FILES) ||
    g_error_matches (error, G_IO_ERROR, G_IO_ERROR_TIMED_OUT);
}

static inline void
check_resource_error (const GError *error)
{
  if (is_resource_error (error))
    {
      g_printerr ("Cannot complete library operation: %s\n", error->message);
      exit (EX_SOFTWARE);
    }
}

#define CALL_API(function, ...) \
  (g_printerr ("api-call " #function "\n"), function (__VA_ARGS__))
#define TRACE_SIGNAL(owner, name) \
  g_printerr ("signal-event " #owner "." name "\n")

/* Extensions return -1 for commands they do not handle. */
int blackbox_extension_main (int argc, char **argv);

#endif
