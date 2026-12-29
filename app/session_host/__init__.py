"""The session host (V4.4): a process of its own that holds the vault and reads import files.

Plain passwords exist in this process and in the page that the user looks at, nowhere else. It is started with
``--session-host``, listens on 127.0.0.1 only and can be killed at any time without touching the monitoring,
which it never loads. How the daemon talks to it: ``app.core.session_host_protocol``.
"""
