"""mainframe_rag: importing the package forces the embedding runtime's usage telemetry off."""

import os

# onnxruntime (FastEmbed's runtime; the Qdrant client imports it too) reads this when it loads.
# Without it the library writes a device id and a queue of usage events, which hold the
# interpreter's path, under the home directory, and longer-lived processes send that queue.
# Forced, not a default: no deployment has a reason to turn it on, so the environment cannot.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
