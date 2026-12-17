"""Confirm that a release image can still be pulled before deploying it. Read-only."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

MISSING = ('not found', 'manifest unknown', 'name unknown')
ATTEMPTS = 3


def inspect(image, user, password):
    """Return skopeo's error for the image, or None when the registry has it."""
    host = image.split('/')[0]
    with tempfile.TemporaryDirectory() as folder:
        # Readable by this user only, and never on a command line.
        auth = Path(folder)/'auth.json'
        auth.touch(mode=0o600)
        token = base64.b64encode(f'{user}:{password}'.encode()).decode()
        auth.write_text(json.dumps({'auths': {host: {'auth': token}}}))
        try:
            result = subprocess.run(['skopeo', 'inspect', '--raw', '--authfile', str(auth), 'docker://'+image],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return 'the registry did not answer in time'
    if result.returncode == 0:
        return None
    return (result.stderr.strip().splitlines() or ['skopeo failed without a message'])[-1]


def image_problem(image):
    """Explain why the image must not be deployed, or return None.

    Argo would otherwise wait for a hook Job that can never pull its image, and
    the failed deployment would pause delivery.
    """
    user, password = os.environ.get('REGISTRY_READER_USER'), os.environ.get('REGISTRY_READER_PASSWORD')
    if not user or not password:
        print('Image check skipped: REGISTRY_READER_USER and REGISTRY_READER_PASSWORD are not set')
        return None
    for attempt in range(ATTEMPTS):
        error = inspect(image, user, password)
        if error is None:
            return None
        if any(text in error.lower() for text in MISSING):
            return f'the registry no longer has {image}. Build a new application image, then deploy its release'
        if attempt+1 < ATTEMPTS:
            time.sleep(5)
    return f'could not check that the registry has {image}: {error}'
