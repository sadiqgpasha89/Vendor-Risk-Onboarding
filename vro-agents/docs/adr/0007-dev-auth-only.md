# ADR-0007: Dev bearer auth only
Status: accepted for reference build
Decision: `Bearer dev.<user>.<role>[.<tenant>]`, enabled by VRO_DEV_AUTH=1. Roles are enforced server-side in the policy gates (segregation of duties, tier-based approver roles).
Consequences: Production needs OIDC/SAML in front, rate limiting (absent), secrets management and a real tenant model. Do not expose a dev-auth instance.

Update (2026-12-01): OIDC ([ADR-0008](0008-oidc-jwt-auth.md)) and rate limiting ([ADR-0009](0009-rate-limiting.md)) have since been added, and production configuration refuses dev auth. OIDC has not been tested against a real identity provider.
