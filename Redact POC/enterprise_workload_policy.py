"""Unconnected claims-policy experiment; this does not authenticate tokens.

Never pass request headers, decoded tokens or other unverified claims here.
This module must not be used to authorize live work.
"""

import uuid
from urllib.parse import urlsplit


class EnterpriseWorkloadPolicyError(Exception):
    pass


def _guid(value):
    if not isinstance(value, str):
        raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required")
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required") from error
    if str(parsed) != value or not parsed.int:
        raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required")
    return value


class EnterpriseWorkloadPolicy:
    """Compare claims only after a trusted platform has authenticated the token."""

    def __init__(self, *, tenant_id, principal_id, client_id, audience, issuer, role):
        self.tenant_id = _guid(tenant_id)
        self.principal_id = _guid(principal_id)
        self.client_id = _guid(client_id)
        self.audience = _guid(audience)
        if not isinstance(issuer, str) or not issuer or issuer != issuer.strip():
            raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required")
        try:
            parsed = urlsplit(issuer)
            host = parsed.hostname
        except ValueError as error:
            raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required") from error
        if (parsed.scheme != "https" or not host or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or any(character.isspace() or ord(character) < 32 or ord(character) == 127
                       for character in issuer)):
            raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required")
        if not isinstance(role, str) or not role or role != role.strip():
            raise EnterpriseWorkloadPolicyError("An explicit identity configuration is required")
        self.issuer = issuer
        self.role = role

    def check_authenticated_claims(self, claims):
        if (not isinstance(claims, dict) or claims.get("ver") != "2.0"
                or claims.get("idtyp") != "app" or "scp" in claims
                or claims.get("tid") != self.tenant_id or claims.get("oid") != self.principal_id
                or claims.get("azp") != self.client_id or claims.get("aud") != self.audience
                or claims.get("iss") != self.issuer):
            raise EnterpriseWorkloadPolicyError("The workload claims are not permitted")
        roles = claims.get("roles")
        if (not isinstance(roles, list) or not roles
                or any(not isinstance(role, str) or not role for role in roles)
                or self.role not in roles):
            raise EnterpriseWorkloadPolicyError("The workload claims are not permitted")
