"""Stable identifiers for Enterprise document and email jobs."""

import hashlib


def enterprise_job_id(kind, source_id):
    return hashlib.sha256((kind + "\0" + source_id).encode("utf-8")).hexdigest()
