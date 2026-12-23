"""Unconnected claims-policy experiment; this does not authenticate tokens.

Never pass request headers, decoded tokens or other unverified claims here.
This module must not be used to authorize live work.
"""

import uuid
from urllib.parse import urlsplit


class EnterpriseWorkloadPolicyError(Exception):
    pass


_AUTHORIZED = object()
_WORKER_NAMESPACE = uuid.UUID("6f1d3c52-8a0b-4e57-9d3a-2b7c41e8a9f0")


class AuthorizedWorkload:
    """Identity proven by validated claims; only the policy can create it."""

    __slots__ = ("tenant_id", "principal_id", "client_id")

    def __init__(self, token, tenant_id, principal_id, client_id):
        if token is not _AUTHORIZED:
            raise EnterpriseWorkloadPolicyError("A workload identity comes only from validated claims")
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "principal_id", principal_id)
        object.__setattr__(self, "client_id", client_id)

    def __setattr__(self, name, value):
        raise AttributeError("AuthorizedWorkload is immutable")

    @property
    def worker_id(self):
        """Stable admission identifier derived from the identity, never supplied by a caller."""
        return uuid.uuid5(_WORKER_NAMESPACE, f"{self.tenant_id}/{self.client_id}/{self.principal_id}").hex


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


class AuthorizedOperator:
    """Run-administration identity proven by validated operator claims; only the policy can create it."""

    __slots__ = ("tenant_id", "principal_id", "client_id")

    def __init__(self, token, tenant_id, principal_id, client_id):
        if token is not _AUTHORIZED:
            raise EnterpriseWorkloadPolicyError("An operator identity comes only from validated claims")
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "principal_id", principal_id)
        object.__setattr__(self, "client_id", client_id)

    def __setattr__(self, name, value):
        raise AttributeError("AuthorizedOperator is immutable")

    @property
    def operator_id(self):
        return f"{self.tenant_id}/{self.client_id}/{self.principal_id}"

    @property
    def worker_id(self):
        """The worker ID this identity would derive, so a run can refuse to assign an operator to itself."""
        return uuid.uuid5(_WORKER_NAMESPACE, self.operator_id).hex


class _ClaimsPolicy:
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


class EnterpriseWorkloadPolicy(_ClaimsPolicy):
    def authorize_validated_claims(self, claims):
        """Return the workload identity for claims already verified by the token validator.

        Identity comes only from these claims, never from headers or worker IDs.
        """
        self.check_authenticated_claims(claims)
        return AuthorizedWorkload(_AUTHORIZED, claims["tid"], claims["oid"], claims["azp"])


class EnterpriseOperatorPolicy(_ClaimsPolicy):
    """Policy for the run-creating operator identity, which workers must not hold."""

    def authorize_validated_claims(self, claims):
        self.check_authenticated_claims(claims)
        return AuthorizedOperator(_AUTHORIZED, claims["tid"], claims["oid"], claims["azp"])


def require_role_separation(worker_policy, operator_policy):
    """Refuse a configuration in which workers could hold the operator's role or identity."""
    if (not isinstance(worker_policy, EnterpriseWorkloadPolicy)
            or not isinstance(operator_policy, EnterpriseOperatorPolicy)):
        raise EnterpriseWorkloadPolicyError("A worker policy and an operator policy are required")
    if (worker_policy.role == operator_policy.role
            or worker_policy.principal_id == operator_policy.principal_id
            or worker_policy.client_id == operator_policy.client_id):
        raise EnterpriseWorkloadPolicyError("Operator and worker roles and identities must be distinct")
