import os

# The version comes from the GitHub release: CI builds release images from the tag v<version> and passes
# it into the image (see the Dockerfile). Images built from main show "main-<commit>", local runs "dev".
__version__ = os.environ.get("SMTP_RELAY_VERSION") or "dev"
__repo_url__ = "https://github.com/Commifreak/smtp-relay"
