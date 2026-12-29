"""gunicorn settings for hai-proxy."""

wsgi_app = "app:create_app()"
bind = "0.0.0.0:7881"

# One worker: panel access is serialized by a lock inside the process.
# A few threads let a request wait for the panel without blocking /healthz.
workers = 1
worker_class = "gthread"
threads = 4
timeout = 60
graceful_timeout = 10
# The root file system is read-only; heartbeat files go to shared memory.
worker_tmp_dir = "/dev/shm"

# Requests are tiny; reject anything that is not.
limit_request_line = 1024
limit_request_fields = 50
limit_request_field_size = 4096

# The app logs every request itself, with the client address from nginx-proxy.
accesslog = None
errorlog = "-"
